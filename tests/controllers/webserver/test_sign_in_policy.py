"""Tests for the sign-in policy: who may use a password and what the login page opens."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.api import CommandMessage
from music_assistant_models.auth import (
    AuthPolicy,
    AuthProviderType,
    Scope,
    SignInMethod,
    SignInOptions,
    User,
    UserRole,
)
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import EventType, ProviderType
from music_assistant_models.errors import (
    AuthenticationRequired,
    InsufficientPermissions,
    InvalidDataError,
)
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.controllers.webserver.auth import AuthenticationManager
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.helpers.auth_providers import AuthFailure
from music_assistant.controllers.webserver.helpers.login_flow import (
    ExternalIdentity,
    LoginFlowError,
    PendingLogin,
)
from music_assistant.controllers.webserver.sign_in_policy import SignInPolicyManager
from music_assistant.models.auth_provider import AuthProvider
from tests.controllers.webserver.conftest import _create_ws_client

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from music_assistant.controllers.webserver import WebserverController

PASSWORD = "password123"
OIDC = "oidc--main"
NO_ADMIN_IDENTITY = "policy_no_admin_identity"
WARNING = "Password sign-in is disabled, but works for all users"


class FakeAuthProvider(AuthProvider):
    """Auth provider whose sign-in method a test describes."""

    method_id: str | None = None
    method_type = "oidc"
    usable = True
    redirects = True

    @property
    def sign_in_method_id(self) -> str:
        """Return the sign-in method id of the test."""
        return self.method_id or self.instance_id

    @property
    def login_provider_type(self) -> str:
        """Return the type of the test."""
        return self.method_type

    @property
    def sign_in_available(self) -> bool:
        """Return whether the method can be used."""
        return self.usable

    @property
    def unavailable_reason(self) -> str | None:
        """Return why the method can not be used."""
        return "idp_unreachable"

    @property
    def requires_redirect(self) -> bool:
        """Return whether the method signs in through the browser."""
        return self.redirects

    async def build_authorization_url(self, pending: PendingLogin) -> str:
        """Return a fixed authorization URL."""
        return f"https://idp.example/authorize?state={pending.state}"

    async def complete_authorization(
        self, pending: PendingLogin, params: Mapping[str, str]
    ) -> ExternalIdentity:
        """Refuse every sign-in."""
        raise LoginFlowError("login_failed")


@pytest.fixture
async def auth_manager(webserver: WebserverController) -> AsyncGenerator[AuthenticationManager]:
    """
    Provide an authentication manager on a fresh auth.db, with its commands on the API.

    :param webserver: The webserver of a minimal server.
    """
    auth = webserver.auth
    mass = webserver.mass
    webserver.config = await mass.config.get_core_config("webserver")
    mass.music = MagicMock()
    mass.music.database.delete = AsyncMock()
    mass.music.database.execute = AsyncMock()
    mass.music.database.commit = AsyncMock()
    # names the queue in the text of an error
    mass.player_queues = MagicMock()
    await auth.setup()
    commands: tuple[Any, ...] = (
        auth.get_providers,
        auth.get_sign_in_options,
        auth.get_policy,
        auth.update_policy,
    )
    for command in commands:
        mass.register_api_command(
            command.api_cmd,
            command,
            authenticated=command.api_authenticated,
            required_scope=command.api_required_scope,
        )
    try:
        yield auth
    finally:
        set_current_user(None)
        await auth.close()


def _load_provider(
    auth: AuthenticationManager, instance_id: str = OIDC, name: str = "Company login"
) -> FakeAuthProvider:
    """
    Set up and load an auth provider on the server and return it.

    :param auth: The authentication manager.
    :param instance_id: The instance id of the provider.
    :param name: The label of its sign-in button.
    """
    manifest, conf = _set_up_provider(auth, instance_id, name)
    provider = FakeAuthProvider(auth.mass, manifest, conf)
    provider.available = True
    auth.mass._providers[instance_id] = provider
    return provider


def _set_up_provider(
    auth: AuthenticationManager,
    instance_id: str,
    name: str,
    provider_type: ProviderType = ProviderType.AUTH,
) -> tuple[ProviderManifest, ProviderConfig]:
    """
    Store the config of an enabled provider and make its manifest known, without loading it.

    :param auth: The authentication manager.
    :param instance_id: The instance id of the provider.
    :param name: The name of the provider.
    :param provider_type: The type of the provider.
    """
    domain = instance_id.split("--", maxsplit=1)[0]
    manifest = ProviderManifest.from_dict(
        {
            "type": provider_type.value,
            "domain": domain,
            "name": name,
            "description": "Signs nobody in",
            "codeowners": [],
            "icon": "mdi-key",
            "multi_instance": True,
            "depends_on": "hass" if domain == "hass_auth" else None,
        }
    )
    conf = ProviderConfig(
        values={}, type=provider_type, domain=domain, instance_id=instance_id, name=name
    )
    auth.mass._provider_manifests[domain] = manifest
    auth.mass.config.set(f"{CONF_PROVIDERS}/{instance_id}", conf.to_raw())
    return manifest, conf


def _load_home_assistant(auth: AuthenticationManager) -> FakeAuthProvider:
    """
    Load an auth provider that clients know as the Home Assistant sign-in.

    :param auth: The authentication manager.
    """
    _set_up_provider(auth, "hass", "Home Assistant", ProviderType.PLUGIN)
    provider = _load_provider(auth, "hass_auth", "Home Assistant")
    provider.method_id = provider.method_type = AuthProviderType.HOME_ASSISTANT.value
    return provider


async def _create_user(
    auth: AuthenticationManager,
    username: str,
    role: UserRole = UserRole.USER,
    provider_id: str | None = None,
) -> User:
    """
    Create a user with a password.

    :param auth: The authentication manager.
    :param username: The username.
    :param role: The role.
    :param provider_id: The auth provider to link an identity of, None for no identity.
    """
    user = await auth.create_user_with_api(username, PASSWORD, role=role)
    if provider_id:
        await _link(auth, user, provider_id)
    return user


async def _link(auth: AuthenticationManager, user: User, provider_id: str = OIDC) -> None:
    """
    Link an identity to a user.

    :param auth: The authentication manager.
    :param user: The user.
    :param provider_id: The instance id of the auth provider of the identity.
    """
    await auth.identities.add_identity(
        user.user_id,
        provider_id,
        ExternalIdentity(AuthProviderType.OIDC, "https://idp.example", f"sub-{user.username}"),
    )


async def _unlink_all(auth: AuthenticationManager, user: User) -> None:
    """
    Unlink every identity of a user.

    :param auth: The authentication manager.
    :param user: The user.
    """
    for identity in await auth.identities.get_linked_identities(user.user_id):
        await auth.identities.unlink_identity(user.user_id, identity.identity_id, keep_last=False)


def _set_enabled(auth: AuthenticationManager, instance_id: str, enabled: bool) -> None:
    """
    Store whether a provider is enabled.

    :param auth: The authentication manager.
    :param instance_id: The instance id of the provider.
    :param enabled: The new value.
    """
    auth.mass.config.set(f"{CONF_PROVIDERS}/{instance_id}/enabled", enabled)


async def _login(auth: AuthenticationManager, username: str, password: str = PASSWORD) -> str:
    """
    Sign in with a password and return "ok", or the translation key of the refusal.

    :param auth: The authentication manager.
    :param username: The username.
    :param password: The password.
    """
    result = await auth.login(username, password)
    return str(result.translation_key) if isinstance(result, AuthFailure) else "ok"


async def _send(
    auth: AuthenticationManager, user: User | None, command: str, **args: Any
) -> dict[str, Any]:
    """
    Send a command over a websocket connection and return the answer.

    :param auth: The authentication manager.
    :param user: The user of the connection, None for one that is not signed in.
    :param command: The command.
    :param args: Its arguments.
    """
    client = _create_ws_client(auth.webserver, user=user)
    await client._handle_command(CommandMessage("1", command, args))
    reply = await asyncio.wait_for(client._to_write.get(), timeout=10)
    answer: dict[str, Any] = json.loads(reply or "")
    return answer


async def _stored_policy(auth: AuthenticationManager) -> dict[str, str | None]:
    """
    Return the rows of the policy in the settings table.

    :param auth: The authentication manager.
    """
    rows = await auth.database.get_rows("settings")
    return {row["key"]: row["value"] for row in rows if row["key"].startswith("policy.")}


async def test_the_defaults_need_no_rows(auth_manager: AuthenticationManager) -> None:
    """Without a stored policy passwords work and the login page is shown."""
    await _create_user(auth_manager, "person")
    _load_provider(auth_manager)

    policy = await auth_manager.get_policy()
    options = await auth_manager.get_sign_in_options()

    assert policy == AuthPolicy(cannot_disable_reason=NO_ADMIN_IDENTITY)
    assert (policy.password_login_enabled, policy.auto_launch_provider_id) == (True, None)
    assert (options.password_enabled, options.auto_launch_provider_id) == (True, None)
    assert await _login(auth_manager, "person") == "ok"
    assert await _stored_policy(auth_manager) == {}


async def test_a_password_sign_in_reads_no_policy_by_default(
    auth_manager: AuthenticationManager,
) -> None:
    """The policy costs a sign-in no database query while passwords are switched on."""
    await _create_user(auth_manager, "person")
    connection = auth_manager.database._db
    with (
        patch.object(connection, "execute_fetchall", wraps=connection.execute_fetchall) as fetchall,
        patch.object(connection, "execute", wraps=connection.execute) as execute,
        patch.object(auth_manager, "list_users", wraps=auth_manager.list_users) as list_users,
    ):
        assert await _login(auth_manager, "person") == "ok"

    list_users.assert_not_called()
    queries = [str(call.args[0]) for call in (*fetchall.call_args_list, *execute.call_args_list)]
    assert any("users" in query for query in queries)
    assert not [query for query in queries if "settings" in query or "user_identities" in query]


async def test_an_administrator_without_an_identity_does_not_count(
    auth_manager: AuthenticationManager,
) -> None:
    """An administrator with only a password can not be the way in without passwords."""
    _load_provider(auth_manager)
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN)
    assert not (await auth_manager.get_policy()).can_disable_password_login

    await _link(auth_manager, admin)

    policy = await auth_manager.get_policy()
    assert policy.can_disable_password_login
    assert policy.cannot_disable_reason is None


async def test_the_identity_of_another_role_does_not_count(
    auth_manager: AuthenticationManager,
) -> None:
    """A usable identity only counts when its user is an administrator."""
    _load_provider(auth_manager)
    await _create_user(auth_manager, "admin", UserRole.ADMIN)
    person = await _create_user(auth_manager, "person", provider_id=OIDC)
    assert not (await auth_manager.get_policy()).can_disable_password_login

    await auth_manager.database.update(
        "users", {"user_id": person.user_id}, {"role": UserRole.ADMIN.value}
    )

    assert (await auth_manager.get_policy()).can_disable_password_login


async def test_a_disabled_administrator_does_not_count(
    auth_manager: AuthenticationManager,
) -> None:
    """The identity of an administrator counts only while that account is enabled."""
    _load_provider(auth_manager)
    set_current_user(await _create_user(auth_manager, "admin", UserRole.ADMIN))
    linked = await _create_user(auth_manager, "linked", UserRole.ADMIN, OIDC)
    assert (await auth_manager.get_policy()).can_disable_password_login

    await auth_manager.disable_user(linked.user_id)
    assert not (await auth_manager.get_policy()).can_disable_password_login

    await auth_manager.enable_user(linked.user_id)
    assert (await auth_manager.get_policy()).can_disable_password_login


async def test_only_a_usable_provider_counts(auth_manager: AuthenticationManager) -> None:
    """The identity counts while its provider is loaded, available and uses the browser."""
    await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    # a usable provider that the administrator has no identity of
    _load_provider(auth_manager, "oidc--other")
    assert not (await auth_manager.get_policy()).can_disable_password_login

    provider = _load_provider(auth_manager)
    assert (await auth_manager.get_policy()).can_disable_password_login

    provider.usable = False
    assert not (await auth_manager.get_policy()).can_disable_password_login

    provider.usable = True
    provider.redirects = False
    assert not (await auth_manager.get_policy()).can_disable_password_login


async def test_a_home_assistant_account_counts_with_its_provider_only(
    auth_manager: AuthenticationManager,
) -> None:
    """In the add-on an account is a way in through Ingress, which is no sign-in elsewhere."""
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN)
    await auth_manager.link_user_to_provider(admin, AuthProviderType.HOME_ASSISTANT, "ha-admin")

    auth_manager.mass.running_as_hass_addon = True
    assert "homeassistant" in (await auth_manager.list_users())[0].login_methods

    assert not (await auth_manager.get_policy()).can_disable_password_login

    _load_home_assistant(auth_manager)
    assert (await auth_manager.get_policy()).can_disable_password_login


async def test_passwords_are_not_switched_off_without_an_administrator_identity(
    auth_manager: AuthenticationManager,
) -> None:
    """The update is refused as a whole when the rule does not hold."""
    _load_provider(auth_manager)
    await _create_user(auth_manager, "admin", UserRole.ADMIN)
    await _create_user(auth_manager, "person", provider_id=OIDC)

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_policy(False, OIDC)

    assert excinfo.value.translation_key == NO_ADMIN_IDENTITY
    assert await _stored_policy(auth_manager) == {}
    policy = await auth_manager.get_policy()
    assert (policy.password_login_enabled, policy.auto_launch_provider_id) == (True, None)


async def test_an_update_is_stored_and_survives_a_restart(
    auth_manager: AuthenticationManager,
) -> None:
    """The settings an administrator gives are in force again after a restart."""
    _load_provider(auth_manager)
    await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    expected = AuthPolicy(
        password_login_enabled=False, auto_launch_provider_id=OIDC, can_disable_password_login=True
    )

    assert await auth_manager.update_policy(False, OIDC) == expected
    await auth_manager.close()
    auth_manager.policy = SignInPolicyManager(auth_manager)
    await auth_manager.setup()

    assert await auth_manager.get_policy() == expected


async def test_an_update_tells_the_clients(auth_manager: AuthenticationManager) -> None:
    """A stored change fires the event of the sign-in methods, a refused one does not."""
    events: list[Any] = []
    auth_manager.mass.subscribe(events.append, EventType.AUTH_SIGNIN_METHODS_UPDATED)
    with pytest.raises(InvalidDataError):
        await auth_manager.update_policy(False, None)
    assert not events

    _load_provider(auth_manager)
    await auth_manager.update_policy(True, OIDC)

    assert len(events) == 1


async def test_only_a_browser_sign_in_opens_by_itself(auth_manager: AuthenticationManager) -> None:
    """The provider has to be loaded, sign in through the browser and be named by its method id."""
    _load_provider(auth_manager, "form--main").redirects = False
    _load_home_assistant(auth_manager)

    for refused in ("form--main", "oidc--unknown", "builtin", "hass_auth", ""):
        with pytest.raises(InvalidDataError) as excinfo:
            await auth_manager.update_policy(True, refused)
        assert excinfo.value.translation_key == "policy_auto_launch_invalid"

    policy = await auth_manager.update_policy(True, "homeassistant")
    assert policy.auto_launch_provider_id == "homeassistant"


async def test_the_provider_that_opens_comes_back_with_its_provider(
    auth_manager: AuthenticationManager,
) -> None:
    """The setting survives a save while its provider is not loaded, the login page gets none."""
    provider = _load_provider(auth_manager)
    await auth_manager.update_policy(True, OIDC)

    del auth_manager.mass._providers[OIDC]
    assert (await auth_manager.get_policy()).auto_launch_provider_id == OIDC
    assert (await auth_manager.get_sign_in_options()).auto_launch_provider_id is None
    assert (await auth_manager.update_policy(True, OIDC)).auto_launch_provider_id == OIDC
    with pytest.raises(InvalidDataError):
        await auth_manager.update_policy(True, "oidc--other")

    auth_manager.mass._providers[OIDC] = provider
    assert (await auth_manager.get_sign_in_options()).auto_launch_provider_id == OIDC


async def test_the_commands_need_their_scopes(auth_manager: AuthenticationManager) -> None:
    """Reading needs users.read, changing needs users.manage."""
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN)
    person = await _create_user(auth_manager, "person")
    reader_role = await auth_manager.create_role("Reader", [Scope.USERS_READ])
    reader = await auth_manager.create_user("reader", role=reader_role.role_id)
    update = {"password_login_enabled": True, "auto_launch_provider_id": None}
    refused = InsufficientPermissions.error_code

    assert (await _send(auth_manager, person, "auth/policy"))["error_code"] == refused
    assert (await _send(auth_manager, reader, "auth/policy"))["result"]["password_login_enabled"]
    answer = await _send(auth_manager, reader, "auth/policy/update", **update)
    assert answer["error_code"] == refused
    assert "result" in await _send(auth_manager, admin, "auth/policy/update", **update)
    for command in ("auth/policy", "auth/policy/update"):
        answer = await _send(auth_manager, None, command, **update)
        assert answer["error_code"] == AuthenticationRequired.error_code


async def test_no_provider_over_the_api_clears_the_one_that_opens(
    auth_manager: AuthenticationManager,
) -> None:
    """A null provider means none, and the password setting has to be given."""
    _load_provider(auth_manager)
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)

    async def _update(**args: Any) -> dict[str, Any]:
        return await _send(auth_manager, admin, "auth/policy/update", **args)

    answer = await _update(password_login_enabled=False, auto_launch_provider_id=OIDC)
    assert answer["result"]["auto_launch_provider_id"] == OIDC
    assert "error_code" in await _update(auto_launch_provider_id=None)
    assert (await auth_manager.get_policy()).auto_launch_provider_id == OIDC

    answer = await _update(password_login_enabled=False, auto_launch_provider_id=None)

    assert answer["result"]["auto_launch_provider_id"] is None
    assert answer["result"]["password_login_enabled"] is False
    assert (await auth_manager.get_policy()).auto_launch_provider_id is None


async def test_only_administrators_use_a_password_when_it_is_switched_off(
    auth_manager: AuthenticationManager,
) -> None:
    """A correct password of anybody else is refused with its own reason."""
    _load_provider(auth_manager)
    await _create_user(auth_manager, "linked", UserRole.ADMIN, OIDC)
    await _create_user(auth_manager, "admin", UserRole.ADMIN)
    await _create_user(auth_manager, "person", provider_id=OIDC)
    assert await _login(auth_manager, "person") == "ok"

    await auth_manager.update_policy(False, None)

    assert await _login(auth_manager, "person") == "password_login_disabled"
    assert await _login(auth_manager, "person", "wrong") == "login_failed"
    assert await _login(auth_manager, "admin") == "ok"
    assert await _login(auth_manager, "linked") == "ok"
    # a refusal counts as a failed attempt, as it does for a disabled account
    assert await _login(auth_manager, "person") == "password_login_disabled"
    assert await _login(auth_manager, "person") == "rate_limited"


async def test_a_refused_password_is_no_way_in_when_unlinking(
    auth_manager: AuthenticationManager,
) -> None:
    """Users keep their last identity while the policy refuses their password."""
    _load_provider(auth_manager)
    await _create_user(auth_manager, "linked", UserRole.ADMIN, OIDC)
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    person = await _create_user(auth_manager, "person", provider_id=OIDC)
    await auth_manager.update_policy(False, None)

    set_current_user(person)
    (identity,) = await auth_manager.get_identities()
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.unlink_identity(identity.identity_id)
    assert excinfo.value.translation_key == "last_sign_in_method"

    set_current_user(admin)
    (own,) = await auth_manager.get_identities()
    await auth_manager.unlink_identity(own.identity_id)

    await auth_manager.update_policy(True, None)
    set_current_user(person)
    await auth_manager.unlink_identity(identity.identity_id)
    assert await auth_manager.get_identities() == []


async def test_a_password_that_works_for_a_while_is_no_way_in_when_unlinking(
    auth_manager: AuthenticationManager,
) -> None:
    """Users keep their last identity while passwords only work because the rule does not hold."""
    _load_provider(auth_manager)
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    person = await _create_user(auth_manager, "person", provider_id=OIDC)
    await auth_manager.update_policy(False, None)
    await _unlink_all(auth_manager, admin)
    assert await _login(auth_manager, "person") == "ok"

    set_current_user(person)
    (identity,) = await auth_manager.get_identities()
    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.unlink_identity(identity.identity_id)
    assert excinfo.value.translation_key == "last_sign_in_method"


async def test_the_login_route_follows_the_policy(auth_manager: AuthenticationManager) -> None:
    """The HTTP route of the login page of the server refuses the same user."""
    _load_provider(auth_manager)
    await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    await _create_user(auth_manager, "person")
    await auth_manager.update_policy(False, None)

    async def _post(username: str) -> tuple[int, str | None]:
        request = make_mocked_request("POST", "/auth/login", app=web.Application())
        body = {"credentials": {"username": username, "password": PASSWORD}}
        with (
            patch.object(type(request), "can_read_body", True),
            patch.object(request, "json", AsyncMock(return_value=body)),
        ):
            response = await auth_manager.webserver._handle_auth_login(request)
        return response.status, json.loads(response.text or "{}").get("error")

    assert await _post("person") == (401, "Signing in with a password is disabled")
    assert (await _post("admin"))[0] == 200


async def test_passwords_work_again_while_no_administrator_can_sign_in_elsewhere(
    auth_manager: AuthenticationManager, caplog: pytest.LogCaptureFixture
) -> None:
    """What is in force follows the rule without a change of the setting, with one warning."""
    caplog.set_level(logging.WARNING)
    _load_provider(auth_manager)
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    await _create_user(auth_manager, "person")
    await auth_manager.update_policy(False, None)
    assert await _login(auth_manager, "person") == "password_login_disabled"
    assert not (await auth_manager.get_sign_in_options()).password_enabled
    assert WARNING not in caplog.text

    await _unlink_all(auth_manager, admin)

    for _ in range(3):
        assert await _login(auth_manager, "person") == "ok"
    assert (await auth_manager.get_sign_in_options()).password_enabled
    assert not (await auth_manager.get_policy()).password_login_enabled
    assert caplog.text.count(WARNING) == 1

    await _link(auth_manager, admin)

    assert await _login(auth_manager, "person") == "password_login_disabled"

    await _unlink_all(auth_manager, admin)

    assert await _login(auth_manager, "person") == "ok"
    assert caplog.text.count(WARNING) == 2


async def test_an_unavailable_provider_keeps_passwords_off(
    auth_manager: AuthenticationManager, caplog: pytest.LogCaptureFixture
) -> None:
    """Only administrators use a password while the identity provider can not be reached."""
    provider = _load_provider(auth_manager)
    await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    await _create_user(auth_manager, "person")
    await auth_manager.update_policy(False, None)

    provider.usable = False

    assert await _login(auth_manager, "person") == "password_login_disabled"
    assert await _login(auth_manager, "admin") == "ok"
    assert not (await auth_manager.get_sign_in_options()).password_enabled
    assert await auth_manager.get_policy() == AuthPolicy(
        password_login_enabled=False, can_disable_password_login=True
    )
    assert WARNING not in caplog.text


async def test_passwords_stay_off_until_the_provider_has_loaded(
    auth_manager: AuthenticationManager,
) -> None:
    """A provider that is set up counts from the start of the server."""
    _load_provider(auth_manager)
    await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    await _create_user(auth_manager, "person")
    await auth_manager.update_policy(False, None)

    await auth_manager.close()
    del auth_manager.mass._providers[OIDC]
    auth_manager.policy = SignInPolicyManager(auth_manager)
    await auth_manager.setup()

    assert await _login(auth_manager, "person") == "password_login_disabled"
    assert await _login(auth_manager, "admin") == "ok"
    assert not (await auth_manager.get_sign_in_options()).password_enabled


@pytest.mark.parametrize("removed", [True, False], ids=["removed", "disabled"])
async def test_passwords_work_again_without_the_provider(
    auth_manager: AuthenticationManager, caplog: pytest.LogCaptureFixture, removed: bool
) -> None:
    """A provider that was removed or disabled is no way in, whatever else is set up."""
    _load_provider(auth_manager)
    _load_provider(auth_manager, "oidc--other")
    await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    await _create_user(auth_manager, "person", provider_id="oidc--other")
    await auth_manager.update_policy(False, None)

    if removed:
        auth_manager.mass.config.remove(f"{CONF_PROVIDERS}/{OIDC}")
    else:
        _set_enabled(auth_manager, OIDC, False)
    del auth_manager.mass._providers[OIDC]

    assert await _login(auth_manager, "person") == "ok"
    assert await _login(auth_manager, "admin") == "ok"
    assert (await auth_manager.get_sign_in_options()).password_enabled
    assert await auth_manager.get_policy() == AuthPolicy(
        password_login_enabled=False, cannot_disable_reason=NO_ADMIN_IDENTITY
    )
    assert caplog.text.count(WARNING) == 1


async def test_a_home_assistant_account_keeps_passwords_off_while_hass_is_set_up(
    auth_manager: AuthenticationManager,
) -> None:
    """The Home Assistant sign-in is set up while it and the hass provider are both enabled."""
    _load_home_assistant(auth_manager)
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN)
    await auth_manager.link_user_to_provider(admin, AuthProviderType.HOME_ASSISTANT, "ha-admin")
    await _create_user(auth_manager, "person")
    await auth_manager.update_policy(False, None)

    # it unloads along with hass
    del auth_manager.mass._providers["hass_auth"]
    assert not (await auth_manager.get_sign_in_options()).password_enabled

    for instance_id in ("hass", "hass_auth"):
        _set_enabled(auth_manager, instance_id, False)
        assert (await auth_manager.get_sign_in_options()).password_enabled, instance_id
        _set_enabled(auth_manager, instance_id, True)
        assert not (await auth_manager.get_sign_in_options()).password_enabled, instance_id

    auth_manager.mass.config.remove(f"{CONF_PROVIDERS}/hass")
    assert await _login(auth_manager, "person") == "ok"


async def test_passwords_are_not_switched_off_while_the_provider_is_unavailable(
    auth_manager: AuthenticationManager,
) -> None:
    """To switch passwords off, an administrator has to be able to sign in elsewhere right now."""
    provider = _load_provider(auth_manager)
    await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    provider.usable = False

    with pytest.raises(InvalidDataError) as excinfo:
        await auth_manager.update_policy(False, None)

    assert excinfo.value.translation_key == NO_ADMIN_IDENTITY
    assert (await auth_manager.get_policy()).password_login_enabled


async def test_a_disabled_administrator_does_not_keep_passwords_off(
    auth_manager: AuthenticationManager,
) -> None:
    """The administrator whose identity keeps passwords off has to be enabled."""
    _load_provider(auth_manager)
    set_current_user(await _create_user(auth_manager, "admin", UserRole.ADMIN))
    linked = await _create_user(auth_manager, "linked", UserRole.ADMIN, OIDC)
    await auth_manager.update_policy(False, None)
    assert not (await auth_manager.get_sign_in_options()).password_enabled

    await auth_manager.disable_user(linked.user_id)

    assert (await auth_manager.get_sign_in_options()).password_enabled


async def test_the_other_setting_can_change_while_passwords_work_again(
    auth_manager: AuthenticationManager,
) -> None:
    """A policy that has passwords switched off already is not refused for keeping it so."""
    _load_provider(auth_manager)
    admin = await _create_user(auth_manager, "admin", UserRole.ADMIN, OIDC)
    await auth_manager.update_policy(False, None)
    await _unlink_all(auth_manager, admin)

    policy = await auth_manager.update_policy(False, OIDC)

    assert policy == AuthPolicy(
        password_login_enabled=False,
        auto_launch_provider_id=OIDC,
        cannot_disable_reason=NO_ADMIN_IDENTITY,
    )


async def test_the_login_page_gets_every_loaded_method(auth_manager: AuthenticationManager) -> None:
    """Methods are listed in the order of the buttons, also one that can not be used right now."""
    _load_provider(auth_manager, "oidc--a", "Zulu")
    broken = _load_provider(auth_manager, "oidc--z", "alpha")
    broken.usable = False
    _load_home_assistant(auth_manager)
    await auth_manager.update_policy(True, "oidc--z")

    answer = await _send(auth_manager, None, "auth/signin_methods")

    options = SignInOptions.from_dict(answer["result"])
    assert [method.provider_id for method in options.methods] == [
        "homeassistant",
        "oidc--z",
        "oidc--a",
    ]
    assert options.methods[1] == SignInMethod(
        provider_id="oidc--z",
        provider_type="oidc",
        name="alpha",
        icon="mdi-key",
        available=False,
        unavailable_reason="idp_unreachable",
    )
    assert options.password_enabled
    assert options.auto_launch_provider_id is None
    listed = (await _send(auth_manager, None, "auth/providers"))["result"]
    assert [entry["provider_id"] for entry in listed] == ["builtin", "homeassistant", "oidc--a"]

    broken.usable = True

    answer = await _send(auth_manager, None, "auth/signin_methods")
    assert answer["result"]["auto_launch_provider_id"] == "oidc--z"
